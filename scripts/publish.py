#!/usr/bin/env python3
"""Upload approved Yanxuan novel text to OSS and create Feishu records."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import quote, urlsplit

from prepare_chapters import prepare_chapters as split_novel_into_chapters
from screen_api import METHOD as SCREEN_METHOD
from screen_api import opening_sample_from_text

try:
    import requests
except ImportError as exc:  # pragma: no cover - only reached before dependencies exist
    raise SystemExit(
        "Missing dependency. Run: python -m pip install -r requirements.txt"
    ) from exc

try:
    import oss2
except ImportError:  # Feishu-only discovery does not need OSS.
    oss2 = None


WIKI_TOKEN = "DlQnwwSiQijpRekHFpYcOk78nGf"
TABLE_ID = "tbla9MoKaGH78Qqn"
NAME_FIELD = "名称"
ADAPTATION_COUNT_FIELD = "改编次数"
OSS_FIELD = "oss"
LIKE_COUNT_FIELD = "点赞数"
EXPECTED_FIELD_TYPES = {
    NAME_FIELD: 1,
    ADAPTATION_COUNT_FIELD: 2,
    OSS_FIELD: 15,
    LIKE_COUNT_FIELD: 1,
}
FEISHU_BASE = "https://open.feishu.cn/open-apis"
TIMEOUT = 30
FEISHU_REQUEST_ATTEMPTS = 3
FEISHU_RETRY_DELAY_SECONDS = 1.0
TRANSIENT_FEISHU_STATUS_CODES = {429, 500, 502, 503, 504}
FEISHU_BATCH_SIZE = 20
PUBLISH_CHECKPOINT = ".publish-checkpoint.json"
PUBLISH_CHECKPOINT_VERSION = 2
PUBLISH_LOCK = ".publish.lock"
DEFAULT_CONFIG = Path(__file__).resolve().parent.parent / "assets" / "publisher.env"

REQUIRED_CONFIG = {
    "OSS_ACCESS_KEY_ID",
    "OSS_ACCESS_KEY_SECRET",
    "OSS_ENDPOINT",
    "OSS_BUCKET",
    "FEISHU_APP_ID",
    "FEISHU_APP_SECRET",
}
OPTIONAL_CONFIG = {
    "OSS_ROOT",
    "OSS_PUBLIC_BASE_URL",
}
ALLOWED_CONFIG = REQUIRED_CONFIG | OPTIONAL_CONFIG


class PublishError(RuntimeError):
    pass


class FeishuAPIError(PublishError):
    def __init__(self, action: str, message: str, *, code: Any = None, request_id: str = ""):
        self.action = action
        self.code = code
        self.request_id = request_id
        details = [f"飞书{action}失败"]
        if code not in (None, ""):
            details.append(f"code={code}")
        if request_id:
            details.append(f"request_id={request_id}")
        super().__init__("：".join([details[0], ", ".join(details[1:] + [message])]))


def load_env_file(path: Path | None) -> dict[str, str]:
    values: dict[str, str] = {}
    if path is None:
        return values
    try:
        lines = path.expanduser().resolve().read_text(encoding="utf-8-sig").splitlines()
    except OSError as exc:
        raise PublishError(f"无法读取配置文件：{path}") from exc

    for line_number, raw_line in enumerate(lines, start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            raise PublishError(f"配置文件第 {line_number} 行缺少 =")
        name, raw_value = line.split("=", 1)
        name = name.strip()
        if name not in ALLOWED_CONFIG:
            raise PublishError(f"配置文件包含未知配置：{name}")
        raw_value = raw_value.strip()
        if raw_value.startswith(("'", '"')):
            try:
                value = ast.literal_eval(raw_value)
            except (SyntaxError, ValueError) as exc:
                raise PublishError(f"配置文件第 {line_number} 行引号不完整") from exc
            if not isinstance(value, str):
                raise PublishError(f"配置文件第 {line_number} 行必须是文本")
        else:
            value = raw_value
        values[name] = value
    return values


def load_config(path: Path | None) -> dict[str, str]:
    values = load_env_file(path)
    missing = sorted(name for name in REQUIRED_CONFIG if not values.get(name, "").strip())
    if missing:
        raise PublishError("缺少配置：" + ", ".join(missing))
    values.setdefault("OSS_ROOT", "yanxuan")
    root = values["OSS_ROOT"].strip().strip("/")
    if not root or "\\" in root or "//" in root or any(part in {"", ".", ".."} for part in root.split("/")):
        raise PublishError("OSS_ROOT 必须是安全的 OSS 路径前缀")
    values["OSS_ROOT"] = root
    if not values.get("OSS_PUBLIC_BASE_URL", "").strip():
        endpoint = urlsplit(values["OSS_ENDPOINT"].strip())
        if endpoint.scheme not in {"http", "https"} or not endpoint.netloc:
            raise PublishError("OSS_ENDPOINT 必须是完整的 HTTP(S) 地址")
        values["OSS_PUBLIC_BASE_URL"] = (
            f"{endpoint.scheme}://{values['OSS_BUCKET'].strip()}.{endpoint.netloc}"
        )
    return values


def load_feishu_config(path: Path | None) -> dict[str, str]:
    values = load_env_file(path)
    missing = sorted(
        name for name in {"FEISHU_APP_ID", "FEISHU_APP_SECRET"}
        if not values.get(name, "").strip()
    )
    if missing:
        raise PublishError("缺少配置：" + ", ".join(missing))
    return values


def safe_title(value: Any) -> str:
    title = str(value or "").strip()
    if not title:
        raise PublishError("小说原名不能为空")
    folder = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title).strip(" .")
    return (folder[:80].rstrip(" .") or "未命名小说")


def require_like_count(value: Any) -> int:
    if isinstance(value, bool):
        raise PublishError("点赞数必须是整数")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise PublishError(f"点赞数无效：{value}") from exc
    if number < 20000:
        raise PublishError(f"点赞数不足 2 万：{number}")
    return number


def prepare_chapters(raw_chapters: Any, novel_title: str) -> list[dict[str, Any]]:
    if not isinstance(raw_chapters, list) or not raw_chapters:
        raise PublishError(f"《{novel_title}》必须包含非空 chapters 数组")

    chapters: list[dict[str, Any]] = []
    for raw_chapter in raw_chapters:
        if not isinstance(raw_chapter, dict):
            raise PublishError(f"《{novel_title}》的章节必须是对象")
        order_value = raw_chapter.get("order")
        if isinstance(order_value, bool) or not isinstance(order_value, int) or order_value < 1:
            raise PublishError(f"《{novel_title}》的章节序号必须是正整数")
        order = order_value

        chapter_title = str(raw_chapter.get("title") or "").strip()
        if not chapter_title:
            raise PublishError(f"《{novel_title}》第 {order} 章缺少章节名称")
        content_path = Path(str(raw_chapter.get("content_path") or "")).expanduser().resolve()
        if content_path.suffix.lower() != ".txt" or content_path.is_symlink() or not content_path.is_file():
            raise PublishError(f"《{novel_title}》第 {order} 章正文 TXT 不存在：{content_path}")
        try:
            decoded = content_path.read_bytes().decode("utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            raise PublishError(f"《{novel_title}》第 {order} 章正文必须是可读的 UTF-8 TXT") from exc
        if not decoded.strip():
            raise PublishError(f"《{novel_title}》第 {order} 章正文为空")

        file_title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", chapter_title).strip(" .")
        chapters.append(
            {
                "order": order,
                "title": chapter_title,
                "file_title": (file_title[:80].rstrip(" .") or f"第{order}章"),
                "content_path": content_path,
            }
        )

    chapters.sort(key=lambda chapter: chapter["order"])
    actual_orders = [chapter["order"] for chapter in chapters]
    expected_orders = list(range(1, len(chapters) + 1))
    if actual_orders != expected_orders:
        raise PublishError(
            f"《{novel_title}》章节序号必须从 1 连续递增；实际为 {actual_orders}"
        )
    if len(chapters) < 2:
        raise PublishError(f"《{novel_title}》必须拆分为至少 2 个章节 TXT，不能整本作为单个正文 TXT 上传")
    width = max(3, len(str(len(chapters))))
    for chapter in chapters:
        chapter["oss_name"] = (
            f"{chapter['order']:0{width}d}-{chapter['file_title']}.txt"
        )
    return chapters


def prepare_item(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise PublishError("publish-manifest.json 中的作品必须是对象")
    title = str(raw.get("title") or "").strip()
    folder_title = safe_title(title)
    like_count = require_like_count(raw.get("like_count"))
    if raw.get("screen_method") != SCREEN_METHOD:
        raise PublishError(f"《{title}》缺少前两章 API 初筛凭据")
    if raw.get("suitable") is not True:
        raise PublishError(f"《{title}》没有被标记为适合海外改编")
    reason = str(raw.get("adaptation_reason") or "").strip()
    if not reason:
        raise PublishError(f"《{title}》缺少海外改编判断理由")

    chapters = prepare_chapters(raw.get("chapters"), title)

    return {
        "title": title,
        "folder_title": folder_title,
        "like_count": like_count,
        "chapters": chapters,
    }


def load_manifest(path: Path) -> list[dict[str, Any]]:
    try:
        document = json.loads(path.expanduser().resolve().read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PublishError(f"无法读取发布清单：{path}") from exc
    items = document.get("items") if isinstance(document, dict) else None
    if not isinstance(items, list) or not items:
        raise PublishError("发布清单必须包含非空 items 数组")
    prepared = [prepare_item(item) for item in items]
    titles = [item["title"] for item in prepared]
    if len(titles) != len(set(titles)):
        raise PublishError("发布清单包含重复的小说名称")
    return prepared


def response_json(response: requests.Response, action: str) -> dict[str, Any]:
    request_id = str(
        response.headers.get("X-Tt-Logid")
        or response.headers.get("X-Request-Id")
        or response.headers.get("X-Lark-Request-Id")
        or ""
    )
    try:
        payload = response.json()
    except ValueError as exc:
        raise FeishuAPIError(
            action,
            f"HTTP {response.status_code}",
            request_id=request_id,
        ) from exc
    if not isinstance(payload, dict) or payload.get("code") != 0:
        message = payload.get("msg", "未知错误") if isinstance(payload, dict) else "响应格式错误"
        code = payload.get("code") if isinstance(payload, dict) else None
        raise FeishuAPIError(action, str(message), code=code, request_id=request_id)
    try:
        response.raise_for_status()
    except requests.RequestException as exc:
        raise FeishuAPIError(
            action,
            f"HTTP {response.status_code}",
            request_id=request_id,
        ) from exc
    return payload


def feishu_request(
    session: requests.Session,
    method: str,
    url: str,
    **kwargs: Any,
) -> requests.Response:
    transient_errors = (
        requests.exceptions.ConnectionError,
        requests.exceptions.SSLError,
        requests.exceptions.Timeout,
    )
    for attempt in range(1, FEISHU_REQUEST_ATTEMPTS + 1):
        try:
            response = session.request(method, url, **kwargs)
        except transient_errors as exc:
            if attempt >= FEISHU_REQUEST_ATTEMPTS:
                raise PublishError(
                    f"飞书连接在 {FEISHU_REQUEST_ATTEMPTS} 次尝试后仍失败：{exc}"
                ) from exc
        else:
            if (
                response.status_code not in TRANSIENT_FEISHU_STATUS_CODES
                or attempt >= FEISHU_REQUEST_ATTEMPTS
            ):
                return response
            response.close()
        time.sleep(FEISHU_RETRY_DELAY_SECONDS * attempt)
    raise AssertionError("unreachable Feishu retry state")


def feishu_token(session: requests.Session, config: dict[str, str]) -> str:
    response = feishu_request(
        session,
        "POST",
        f"{FEISHU_BASE}/auth/v3/tenant_access_token/internal",
        json={"app_id": config["FEISHU_APP_ID"], "app_secret": config["FEISHU_APP_SECRET"]},
        timeout=TIMEOUT,
    )
    payload = response_json(response, "获取访问令牌")
    token = str(payload.get("tenant_access_token") or "")
    if not token:
        raise PublishError("飞书访问令牌为空")
    return token


def resolve_app_token(session: requests.Session, token: str) -> str:
    response = feishu_request(
        session,
        "GET",
        f"{FEISHU_BASE}/wiki/v2/spaces/get_node",
        params={"token": WIKI_TOKEN},
        headers={"Authorization": f"Bearer {token}"},
        timeout=TIMEOUT,
    )
    payload = response_json(response, "解析多维表格")
    node = payload.get("data", {}).get("node", {})
    app_token = str(node.get("obj_token") or "") if isinstance(node, dict) else ""
    if not app_token:
        raise PublishError("飞书 Wiki 链接没有解析到多维表格")
    return app_token


def field_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(field_text(item) for item in value)
    if isinstance(value, dict):
        return "\n".join(field_text(item) for item in value.values())
    return str(value)


def existing_catalog(
    session: requests.Session,
    token: str,
    app_token: str,
    table_id: str = TABLE_ID,
) -> list[dict[str, str]]:
    url = f"{FEISHU_BASE}/bitable/v1/apps/{quote(app_token, safe='')}/tables/{quote(table_id, safe='')}/records"
    headers = {"Authorization": f"Bearer {token}"}
    page_token = ""
    catalog: list[dict[str, str]] = []
    while True:
        params: dict[str, Any] = {"page_size": 500}
        if page_token:
            params["page_token"] = page_token
        payload = response_json(
            feishu_request(
                session,
                "GET",
                url,
                params=params,
                headers=headers,
                timeout=TIMEOUT,
            ),
            "读取现有记录",
        )
        data = payload.get("data", {})
        for record in data.get("items") or []:
            if not isinstance(record, dict):
                continue
            record_id = str(record.get("record_id") or "")
            fields = record.get("fields", {})
            title = field_text(fields.get(NAME_FIELD)).strip() if isinstance(fields, dict) else ""
            if not title:
                continue
            catalog.append({"record_id": record_id, "title": title})
        if not data.get("has_more"):
            break
        page_token = str(data.get("page_token") or "")
        if not page_token:
            raise PublishError("飞书分页响应缺少 page_token")
    return catalog


def validate_table_fields(
    session: requests.Session,
    token: str,
    app_token: str,
    table_id: str = TABLE_ID,
) -> None:
    url = (
        f"{FEISHU_BASE}/bitable/v1/apps/{quote(app_token, safe='')}"
        f"/tables/{quote(table_id, safe='')}/fields"
    )
    payload = response_json(
        feishu_request(
            session,
            "GET",
            url,
            params={"page_size": 100},
            headers={"Authorization": f"Bearer {token}"},
            timeout=TIMEOUT,
        ),
        "校验数据表字段",
    )
    items = payload.get("data", {}).get("items") or []
    fields = {
        str(item.get("field_name") or "").strip(): item.get("type")
        for item in items
        if isinstance(item, dict)
    }
    missing = [name for name in EXPECTED_FIELD_TYPES if name not in fields]
    if missing:
        raise PublishError("飞书数据表缺少字段：" + ", ".join(missing))
    wrong_types = [
        f"{name}(实际 {fields[name]}，需要 {expected})"
        for name, expected in EXPECTED_FIELD_TYPES.items()
        if fields.get(name) != expected
    ]
    if wrong_types:
        raise PublishError("飞书字段类型不匹配：" + ", ".join(wrong_types))


def record_fields(item: dict[str, Any], oss_url: str) -> dict[str, Any]:
    return {
        NAME_FIELD: item["title"],
        ADAPTATION_COUNT_FIELD: 0,
        OSS_FIELD: {"link": oss_url, "text": oss_url},
        LIKE_COUNT_FIELD: str(item["like_count"]),
    }


def batch_write_records(
    session: requests.Session,
    token: str,
    app_token: str,
    entries: list[tuple[dict[str, Any], str]],
    table_id: str = TABLE_ID,
) -> list[dict[str, Any]]:
    if not entries:
        return []
    base = f"{FEISHU_BASE}/bitable/v1/apps/{quote(app_token, safe='')}/tables/{quote(table_id, safe='')}/records"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=utf-8"}
    completed: list[dict[str, Any]] = []
    for start in range(0, len(entries), FEISHU_BATCH_SIZE):
        chunk = entries[start : start + FEISHU_BATCH_SIZE]
        body = {
            "records": [
                {"fields": record_fields(item, oss_url)}
                for item, oss_url in chunk
            ]
        }
        idempotency_source = "\n".join(
            f"{table_id}\0{item['title']}\0{oss_url}" for item, oss_url in chunk
        )
        token_bytes = hashlib.sha256(idempotency_source.encode("utf-8")).digest()[:16]
        client_token = str(uuid.UUID(bytes=token_bytes, version=4))
        try:
            response_json(
                feishu_request(
                    session,
                    "POST",
                    f"{base}/batch_create",
                    params={"client_token": client_token},
                    headers=headers,
                    json=body,
                    timeout=TIMEOUT,
                ),
                "批量新增记录",
            )
        except FeishuAPIError as exc:
            titles = "、".join(item["title"] for item, _ in chunk)
            raise PublishError(f"飞书批次写入失败（{titles}）：{exc}") from exc
        completed.extend(
            {
                "title": item["title"],
                "chapter_count": len(item["chapters"]),
                "oss_url": oss_url,
                "feishu": "created",
            }
            for item, oss_url in chunk
        )
    return completed


def object_prefix(config: dict[str, str], item: dict[str, Any]) -> str:
    return f"{config['OSS_ROOT']}/{item['folder_title']}"


def object_key(config: dict[str, str], item: dict[str, Any], chapter: dict[str, Any]) -> str:
    return f"{object_prefix(config, item)}/{chapter['oss_name']}"


def public_url(config: dict[str, str], prefix: str) -> str:
    return f"{config['OSS_PUBLIC_BASE_URL'].rstrip('/')}/{quote(prefix, safe='/')}/"


def path_within_root(candidate: Path, root: Path) -> bool:
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def build_manifest_from_run_state(run_state_path: Path) -> Path:
    resolved_state = run_state_path.expanduser().resolve()
    run_directory = resolved_state.parent
    try:
        state = json.loads(resolved_state.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PublishError(f"无法读取运行状态：{resolved_state}") from exc
    if not isinstance(state, dict) or state.get("mode") != "full-delivery":
        raise PublishError("--run-state 只接受直接交付模式的 run-state.json")
    target = state.get("target")
    candidates = state.get("candidates")
    if isinstance(target, bool) or not isinstance(target, int) or target < 1:
        raise PublishError("run-state.json 的 target 无效")
    if not isinstance(candidates, list):
        raise PublishError("run-state.json 缺少 candidates 数组")

    selected = [
        candidate
        for candidate in candidates
        if isinstance(candidate, dict)
        and candidate.get("status") == "reviewed"
        and candidate.get("verdict") == "Suitable"
        and candidate.get("screenMethod") == SCREEN_METHOD
        and candidate.get("extractionComplete") is True
    ]
    if len(selected) < target and not state.get("feedExhausted"):
        raise PublishError(f"合格作品尚未达到目标：{len(selected)}/{target}")
    if not selected:
        raise PublishError("没有可发布的 Suitable 作品")

    items: list[dict[str, Any]] = []
    for candidate in selected:
        title = str(candidate.get("title") or "").strip()
        decoded_path = Path(str(candidate.get("decodedTextPath") or "")).expanduser().resolve()
        if not title:
            raise PublishError("Suitable 作品缺少标题")
        if not path_within_root(decoded_path, run_directory) or not decoded_path.is_file():
            raise PublishError(f"《{title}》缺少运行目录内的完整解码正文")
        expected_hash = str(candidate.get("decodedSha256") or "").strip()
        receipt = candidate.get("screeningReceipt") or {}
        receipt_hash = str(receipt.get("fullDecodedSha256") or "").strip()
        actual_hash = hashlib.sha256(decoded_path.read_bytes()).hexdigest()
        if not expected_hash or receipt_hash != expected_hash or actual_hash != expected_hash:
            raise PublishError(f"《{title}》完整正文哈希校验失败")
        if (
            receipt.get("method") != SCREEN_METHOD
            or not str(receipt.get("model") or "").strip()
            or not str(receipt.get("promptVersion") or "").strip()
            or receipt.get("chapterCount") != 2
            or not str(receipt.get("sampleSha256") or "").strip()
        ):
            raise PublishError(f"《{title}》前两章 API 初筛凭据无效")
        sample_max_chars = receipt.get("sampleMaxChars")
        if isinstance(sample_max_chars, bool) or not isinstance(sample_max_chars, int):
            raise PublishError(f"《{title}》前两章采样长度无效")
        sample = opening_sample_from_text(
            decoded_path.read_text(encoding="utf-8-sig"),
            sample_max_chars,
        )
        if sample["sha256"] != receipt["sampleSha256"]:
            raise PublishError(f"《{title}》前两章采样哈希校验失败")
        section_count = candidate.get("sectionCount")
        if isinstance(section_count, bool) or not isinstance(section_count, int) or section_count < 1:
            raise PublishError(f"《{title}》缺少完整章节提取凭据")
        chapter_result = split_novel_into_chapters(
            decoded_path,
            run_directory / safe_title(title),
            6000,
        )
        items.append(
            {
                "title": title,
                "like_count": candidate.get("likeCount"),
                "screen_method": SCREEN_METHOD,
                "suitable": True,
                "adaptation_reason": str(candidate.get("reason") or "").strip(),
                "chapters": chapter_result["chapters"],
            }
        )

    manifest_path = run_directory / "publish-manifest.json"
    temporary_path = run_directory / f".{manifest_path.name}.{uuid.uuid4().hex}.tmp"
    try:
        temporary_path.write_text(
            json.dumps({"items": items}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        temporary_path.replace(manifest_path)
    except OSError as exc:
        temporary_path.unlink(missing_ok=True)
        raise PublishError(f"无法生成发布清单：{manifest_path}") from exc
    return manifest_path


def build_cleanup_plan(
    manifest_path: Path,
    manifest_items: list[dict[str, Any]],
) -> list[str]:
    root = manifest_path.expanduser().resolve().parent
    state_path = root / "run-state.json"
    paths: set[Path] = {
        chapter["content_path"].resolve()
        for item in manifest_items
        for chapter in item["chapters"]
    }
    paths.add(manifest_path.expanduser().resolve())
    state: dict[str, Any] = {}
    if state_path.is_file():
        try:
            loaded_state = json.loads(state_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            raise PublishError(f"无法为清理读取 run-state.json：{exc}") from exc
        if isinstance(loaded_state, dict):
            state = loaded_state
    candidates = state.get("candidates", [])
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        values = [candidate.get(key) for key in ("rawTextPath", "fontPath", "decodedTextPath")]
        values.extend(candidate.get("artifactPaths") or [])
        for value in values:
            if value:
                paths.add(Path(str(value)).expanduser().resolve())

    relative_paths: list[str] = []
    for candidate in paths:
        if candidate == state_path or not path_within_root(candidate, root):
            raise PublishError(f"拒绝清理运行目录以外的路径：{candidate}")
        relative_paths.append(candidate.relative_to(root).as_posix())
    return sorted(set(relative_paths))


def cleanup_local_artifacts(root: Path, relative_paths: list[str]) -> dict[str, Any]:
    resolved_root = root.expanduser().resolve()
    state_path = resolved_root / "run-state.json"
    errors: list[str] = []
    paths: set[Path] = set()
    for raw_path in relative_paths:
        relative = Path(str(raw_path))
        candidate = (resolved_root / relative).resolve()
        if relative.is_absolute() or candidate == state_path or not path_within_root(candidate, resolved_root):
            errors.append(f"refused to delete path outside run directory: {raw_path}")
            continue
        paths.add(candidate)

    removed: list[str] = []
    parent_directories: set[Path] = set()
    for candidate in sorted(paths, key=lambda value: len(value.parts), reverse=True):
        parent_directories.add(candidate.parent)
        try:
            if candidate.exists() or candidate.is_symlink():
                candidate.unlink()
                removed.append(str(candidate.relative_to(resolved_root)))
        except OSError as exc:
            errors.append(f"could not delete {candidate}: {exc}")

    for directory in sorted(parent_directories, key=lambda value: len(value.parts), reverse=True):
        current = directory
        while current != resolved_root and path_within_root(current, resolved_root):
            try:
                current.rmdir()
            except OSError:
                break
            current = current.parent

    return {"ok": not errors, "removed": removed, "errors": errors}


def checkpoint_path(run_state_path: Path) -> Path:
    return run_state_path.expanduser().resolve().parent / PUBLISH_CHECKPOINT


def configure_utf8_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="backslashreplace")


@contextmanager
def publication_lock(root: Path):
    resolved_root = root.expanduser().resolve()
    resolved_root.mkdir(parents=True, exist_ok=True)
    lock_path = resolved_root / PUBLISH_LOCK
    handle = lock_path.open("a+b")
    handle.seek(0, os.SEEK_END)
    if handle.tell() == 0:
        handle.write(b"\0")
        handle.flush()
    handle.seek(0)
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        raise PublishError(f"同一运行目录已有发布进程：{resolved_root}") from exc
    try:
        yield
    finally:
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                pass


def manifest_fingerprint(items: list[dict[str, Any]]) -> str:
    document: list[dict[str, Any]] = []
    for item in items:
        chapters = []
        for chapter in item["chapters"]:
            chapters.append(
                {
                    "order": chapter["order"],
                    "oss_name": chapter["oss_name"],
                    "sha256": hashlib.sha256(chapter["content_path"].read_bytes()).hexdigest(),
                }
            )
        document.append({"title": item["title"], "chapters": chapters})
    serialized = json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def write_checkpoint(path: Path, payload: dict[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(path)
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        raise PublishError(f"无法保存发布检查点：{path}") from exc


def load_checkpoint(run_state_path: Path) -> dict[str, Any] | None:
    path = checkpoint_path(run_state_path)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PublishError(f"无法读取发布检查点：{path}") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("version") != PUBLISH_CHECKPOINT_VERSION
        or Path(str(payload.get("run_state") or "")).resolve() != run_state_path.expanduser().resolve()
        or not isinstance(payload.get("cleanup_paths"), list)
        or not isinstance(payload.get("uploaded"), list)
        or any(not isinstance(item, dict) for item in payload.get("uploaded", []))
        or not isinstance(payload.get("completed"), list)
        or not isinstance(payload.get("skipped_existing"), list)
        or not isinstance(payload.get("cleanup"), dict)
        or not isinstance(payload.get("manifest_fingerprint"), str)
        or payload.get("stage") not in {"uploading", "oss_complete", "remote_complete", "cleanup_complete"}
    ):
        raise PublishError(f"发布检查点无效：{path}")
    return payload


def checkpoint_result(saved: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": saved.get("stage") == "cleanup_complete" and saved.get("cleanup", {}).get("ok") is True,
        "completed": saved.get("completed") or [],
        "skipped_existing": saved.get("skipped_existing") or [],
        "oss_uploaded": [item.get("title") for item in saved.get("uploaded") or []],
        "cleanup": saved.get("cleanup") or {"ok": False, "errors": []},
        "stage": saved.get("stage"),
    }


def uploaded_entry_matches(entry: Any, item: dict[str, Any], oss_url: str) -> bool:
    return (
        isinstance(entry, dict)
        and entry.get("title") == item["title"]
        and entry.get("oss_url") == oss_url
        and entry.get("chapter_names") == [chapter["oss_name"] for chapter in item["chapters"]]
    )


def emit(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)
        return
    if payload.get("ok") and payload.get("config_valid"):
        print("Configuration valid")
    elif payload.get("ok") and "existing" in payload:
        print(f"Existing Feishu records: {payload['count']}")
    elif payload.get("ok"):
        for item in payload["completed"]:
            print(
                f"{item['title']}: chapters={item['chapter_count']} "
                f"{item['oss_url']} ({item['feishu']})"
            )
    else:
        detail = payload.get("error") or "; ".join(payload.get("cleanup", {}).get("errors", [])) or "publish failed"
        print(f"ERROR: {detail}", file=sys.stderr)


def run(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    if args.check_config:
        try:
            load_config(args.config)
            load_feishu_config(args.config)
            return 0, {"ok": True, "config_valid": True}
        except Exception as exc:
            return 2, {"ok": False, "config_valid": False, "error": str(exc)}

    if args.list_existing:
        try:
            config = load_feishu_config(args.config)
            session = requests.Session()
            token = feishu_token(session, config)
            app_token = resolve_app_token(session, token)
            validate_table_fields(session, token, app_token, TABLE_ID)
            catalog = existing_catalog(session, token, app_token, TABLE_ID)
            return 0, {
                "ok": True,
                "count": len(catalog),
                "existing": {
                    "titles": sorted({item["title"] for item in catalog if item["title"]}),
                },
            }
        except Exception as exc:
            return 2, {"ok": False, "error": str(exc)}

    saved: dict[str, Any] | None = None
    if args.run_state is not None:
        try:
            saved = load_checkpoint(args.run_state)
            if saved is not None and saved["stage"] == "cleanup_complete":
                return 0, checkpoint_result(saved)
            if saved is not None and saved["stage"] == "remote_complete":
                root = args.run_state.expanduser().resolve().parent
                cleanup = cleanup_local_artifacts(root, saved["cleanup_paths"])
                saved["cleanup"] = cleanup
                if cleanup["ok"]:
                    saved["stage"] = "cleanup_complete"
                write_checkpoint(checkpoint_path(args.run_state), saved)
                return (0 if cleanup["ok"] else 2), checkpoint_result(saved)
        except Exception as exc:
            return 2, {"ok": False, "completed": [], "error": str(exc)}

    try:
        if args.run_state is not None:
            manifest_path = build_manifest_from_run_state(args.run_state)
        elif args.manifest is not None:
            manifest_path = args.manifest.expanduser().resolve()
        else:
            raise PublishError("缺少 publish-manifest.json 路径")
        config = load_config(args.config)
        manifest_items = load_manifest(manifest_path)
        fingerprint = manifest_fingerprint(manifest_items)
        if saved is not None and saved.get("manifest_fingerprint") != fingerprint:
            raise PublishError("发布内容已变化，拒绝复用旧检查点")
        cleanup_paths = build_cleanup_plan(manifest_path, manifest_items)
        session = requests.Session()
        token = feishu_token(session, config)
        app_token = resolve_app_token(session, token)
        validate_table_fields(session, token, app_token, TABLE_ID)
        catalog = existing_catalog(session, token, app_token, TABLE_ID)
        existing_titles = {record["title"] for record in catalog}
        skipped_existing = [
            item["title"] for item in manifest_items if item["title"] in existing_titles
        ]
        items = [item for item in manifest_items if item["title"] not in existing_titles]
        checkpoint = saved
        if args.run_state is not None and checkpoint is None:
            checkpoint = {
                "version": PUBLISH_CHECKPOINT_VERSION,
                "run_state": str(args.run_state.expanduser().resolve()),
                "manifest_fingerprint": fingerprint,
                "stage": "uploading",
                "uploaded": [],
                "completed": [],
                "skipped_existing": skipped_existing,
                "cleanup_paths": cleanup_paths,
                "cleanup": {"ok": False, "errors": []},
            }
        if checkpoint is not None:
            checkpoint["skipped_existing"] = skipped_existing
            checkpoint["cleanup_paths"] = cleanup_paths
            write_checkpoint(checkpoint_path(args.run_state), checkpoint)
        uploaded_by_title = {
            str(entry.get("title") or ""): entry
            for entry in (checkpoint.get("uploaded") if checkpoint is not None else [])
            if isinstance(entry, dict)
        }
        pending_uploads = [
            item
            for item in items
            if not uploaded_entry_matches(
                uploaded_by_title.get(item["title"]),
                item,
                public_url(config, object_prefix(config, item)),
            )
        ]
        bucket = None
        if pending_uploads:
            if oss2 is None:
                raise PublishError("缺少 oss2；请安装 requirements.txt")
            auth = oss2.Auth(config["OSS_ACCESS_KEY_ID"], config["OSS_ACCESS_KEY_SECRET"])
            bucket = oss2.Bucket(auth, config["OSS_ENDPOINT"], config["OSS_BUCKET"])
    except Exception as exc:
        return 2, {"ok": False, "completed": [], "error": str(exc)}

    uploaded: list[tuple[dict[str, Any], str]] = []
    for item in items:
        prefix = object_prefix(config, item)
        url = public_url(config, prefix)
        existing_upload = uploaded_by_title.get(item["title"])
        if uploaded_entry_matches(existing_upload, item, url):
            uploaded.append((item, url))
            continue
        uploaded_chapters: list[str] = []
        for chapter in item["chapters"]:
            key = object_key(config, item, chapter)
            try:
                assert bucket is not None
                bucket.put_object_from_file(key, str(chapter["content_path"]))
            except Exception as exc:
                return 2, {
                    "ok": False,
                    "completed": [],
                    "oss_uploaded": [entry[0]["title"] for entry in uploaded],
                    "failed": {
                        "title": item["title"],
                        "chapter_order": chapter["order"],
                        "chapter_title": chapter["title"],
                        "uploaded_chapters": uploaded_chapters,
                        "oss_url": url,
                    },
                    "error": str(exc),
                }
            uploaded_chapters.append(chapter["oss_name"])
        uploaded.append((item, url))
        if checkpoint is not None:
            entry = {
                "title": item["title"],
                "oss_url": url,
                "chapter_names": uploaded_chapters,
            }
            checkpoint["uploaded"] = [
                value for value in checkpoint["uploaded"] if value.get("title") != item["title"]
            ] + [entry]
            checkpoint["stage"] = "uploading"
            write_checkpoint(checkpoint_path(args.run_state), checkpoint)
    if checkpoint is not None:
        checkpoint["stage"] = "oss_complete"
        write_checkpoint(checkpoint_path(args.run_state), checkpoint)
    try:
        write_token = feishu_token(session, config)
        completed = batch_write_records(session, write_token, app_token, uploaded, TABLE_ID)
    except Exception as exc:
        return 2, {
            "ok": False,
            "completed": [],
            "oss_uploaded": [entry[0]["title"] for entry in uploaded],
            "error": str(exc),
        }
    if args.run_state is not None:
        try:
            assert checkpoint is not None
            checkpoint["stage"] = "remote_complete"
            checkpoint["completed"] = completed
            checkpoint["skipped_existing"] = skipped_existing
            write_checkpoint(checkpoint_path(args.run_state), checkpoint)
        except Exception as exc:
            return 2, {
                "ok": False,
                "completed": completed,
                "skipped_existing": skipped_existing,
                "error": str(exc),
            }
    cleanup = cleanup_local_artifacts(manifest_path.expanduser().resolve().parent, cleanup_paths)
    if args.run_state is not None:
        try:
            assert checkpoint is not None
            checkpoint["cleanup"] = cleanup
            if cleanup["ok"]:
                checkpoint["stage"] = "cleanup_complete"
            write_checkpoint(checkpoint_path(args.run_state), checkpoint)
        except Exception as exc:
            cleanup["ok"] = False
            cleanup["errors"].append(f"could not save publish checkpoint: {exc}")
    return (0 if cleanup["ok"] else 2), {
        "ok": cleanup["ok"],
        "completed": completed,
        "skipped_existing": skipped_existing,
        "oss_uploaded": [entry[0]["title"] for entry in uploaded],
        "cleanup": cleanup,
        "stage": "cleanup_complete" if cleanup["ok"] else "remote_complete",
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, nargs="?", help="publish-manifest.json path")
    parser.add_argument("--run-state", type=Path, help="generate the manifest from run-state.json")
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG,
        help="publisher env file (defaults to the bundled assets/publisher.env)",
    )
    parser.add_argument("--check-config", action="store_true", help="validate configuration without external access")
    parser.add_argument("--list-existing", action="store_true", help="read existing Feishu records without OSS access")
    parser.add_argument("--json", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    configure_utf8_streams()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.manifest is not None and args.run_state is not None:
        parser.error("manifest and --run-state cannot be used together")
    if args.check_config or args.list_existing:
        code, payload = run(args)
        emit(payload, args.json)
        return code

    publication_path = args.run_state or args.manifest
    if publication_path is None:
        parser.error("缺少 publish-manifest.json 或 --run-state")
    try:
        with publication_lock(publication_path.expanduser().resolve().parent):
            code, payload = run(args)
            emit(payload, args.json)
            if code == 0 and args.run_state is not None:
                saved = load_checkpoint(args.run_state)
                if saved is not None and saved.get("stage") == "cleanup_complete":
                    checkpoint_path(args.run_state).unlink(missing_ok=True)
            return code
    except PublishError as exc:
        emit({"ok": False, "completed": [], "error": str(exc)}, args.json)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
