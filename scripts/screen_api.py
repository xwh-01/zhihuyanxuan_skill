#!/usr/bin/env python3
"""Screen locally cached Yanxuan openings with an OpenAI-compatible API."""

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
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import urlsplit

import requests

from prepare_chapters import ChapterError, paragraphs_from_text, split_at_headings, split_by_size


DEFAULT_CONFIG = Path(__file__).resolve().parent.parent / "assets" / "screener.env"
SCREEN_LOCK = ".screen.lock"
PROMPT_VERSION = "opening-localization-v2-hard-gates"
METHOD = "title_first_two_chapters_api"
CONFIG_NAMES = {
    "SCREEN_API_KEY",
    "SCREEN_API_BASE_URL",
    "SCREEN_API_MODEL",
    "SCREEN_API_CONCURRENCY",
    "SCREEN_API_TIMEOUT_SECONDS",
    "SCREEN_API_MAX_ATTEMPTS",
    "SCREEN_SAMPLE_MAX_CHARS",
}
TRANSIENT_STATUS = {408, 409, 429, 500, 502, 503, 504}
HARD_CATEGORY = re.compile(r"仙侠|修仙|修真|宫斗|宅斗|朝堂权谋|古代权谋")
XIANXIA_TERMS = (
    "修仙", "修真", "仙门", "宗门", "灵根", "炼气", "筑基", "金丹", "元婴",
    "渡劫", "飞升", "仙尊", "魔尊", "灵气", "法器", "丹田",
)
XIANXIA_SINGLE_HARD = {"修仙", "修真", "金丹", "元婴", "渡劫", "飞升"}
IMPERIAL_TERMS = (
    "皇帝", "皇后", "太子", "王爷", "侯府", "国公府", "丞相", "尚书", "朝堂",
    "后宫", "圣旨", "东宫", "科举", "嫡庶", "九族", "选秀入宫",
)
LOCAL_SYSTEM_TERMS = (
    "阴曹地府", "阎王", "月老", "孟婆", "判官", "生死簿", "宗祠", "族谱",
    "贞节牌坊", "三从四德", "裹脚", "宗族家法",
)

SYSTEM_PROMPT = """You are performing a preliminary screen for adapting Chinese web fiction for overseas audiences.
Judge only from the title, category metadata, and the supplied opening two chapters. The following are hard rejection rules, even if they could be described as background:
- xianxia/cultivation power systems or Chinese metaphysics;
- palace intrigue, imperial court, dynasty, or official-rank systems central to the setup;
- Chinese rituals, clan customs, or social customs that directly drive the central conflict;
- Chinese dialect, wordplay, policy, or historical knowledge essential to understanding the plot.

If the category explicitly says xianxia, cultivation, palace intrigue, household intrigue, or ancient court politics, you must reject. Never pass an explicit hard-gate category by calling it "only background". Do not reject merely for Chinese names, cities, food, modern workplaces, schools, families, or ordinary cultural details. Do not judge prose quality, morality, copyright, or commercial rights. Outside the hard gates, uncertainty passes.

Return JSON only with this schema:
{"decision":"pass|reject","localization_dependency":"low|medium|high","signals":["short signal"],"reason":"one concise Chinese sentence"}
"""


class ScreenError(RuntimeError):
    pass


def configure_utf8_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="backslashreplace")


def load_env_file(path: Path) -> dict[str, str]:
    try:
        lines = path.expanduser().resolve().read_text(encoding="utf-8-sig").splitlines()
    except OSError as exc:
        raise ScreenError(f"Cannot read screening config: {path}") from exc
    values: dict[str, str] = {}
    for line_number, raw_line in enumerate(lines, start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ScreenError(f"Screening config line {line_number} is missing =")
        name, raw_value = line.split("=", 1)
        name = name.strip()
        if name not in CONFIG_NAMES:
            raise ScreenError(f"Unknown screening config: {name}")
        raw_value = raw_value.strip()
        if raw_value.startswith(("'", '"')):
            try:
                value = ast.literal_eval(raw_value)
            except (SyntaxError, ValueError) as exc:
                raise ScreenError(f"Invalid quotes on screening config line {line_number}") from exc
            if not isinstance(value, str):
                raise ScreenError(f"Screening config line {line_number} must be text")
        else:
            value = raw_value
        values[name] = value
    for name in CONFIG_NAMES:
        if name in os.environ:
            values[name] = os.environ[name]
    return values


def positive_int(values: dict[str, str], name: str, default: int, minimum: int, maximum: int) -> int:
    raw = values.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ScreenError(f"{name} must be an integer") from exc
    if not minimum <= value <= maximum:
        raise ScreenError(f"{name} must be between {minimum} and {maximum}")
    return value


def load_config(path: Path) -> dict[str, Any]:
    values = load_env_file(path)
    key = values.get("SCREEN_API_KEY", "").strip()
    base_url = values.get("SCREEN_API_BASE_URL", "https://api.deepseek.com").strip().rstrip("/")
    model = values.get("SCREEN_API_MODEL", "deepseek-v4-flash").strip()
    parsed = urlsplit(base_url)
    if not key:
        raise ScreenError("SCREEN_API_KEY is missing")
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ScreenError("SCREEN_API_BASE_URL must be a complete HTTP(S) URL")
    if not model:
        raise ScreenError("SCREEN_API_MODEL is missing")
    return {
        "api_key": key,
        "base_url": base_url,
        "model": model,
        "concurrency": positive_int(values, "SCREEN_API_CONCURRENCY", 5, 1, 20),
        "timeout": positive_int(values, "SCREEN_API_TIMEOUT_SECONDS", 120, 10, 600),
        "attempts": positive_int(values, "SCREEN_API_MAX_ATTEMPTS", 3, 1, 8),
        "sample_max_chars": positive_int(values, "SCREEN_SAMPLE_MAX_CHARS", 20000, 2000, 50000),
    }


def path_within_root(candidate: Path, root: Path) -> bool:
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


@contextmanager
def screening_lock(run_directory: Path):
    lock_path = run_directory / SCREEN_LOCK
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
        raise ScreenError(f"A screening process is already using {run_directory}") from exc
    try:
        yield
    finally:
        try:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()
            lock_path.unlink(missing_ok=True)


def opening_sample_from_text(text: str, max_chars: int) -> dict[str, Any]:
    paragraphs = paragraphs_from_text(text)
    if not paragraphs:
        raise ScreenError("Decoded text is empty")
    chapters = split_at_headings(paragraphs)
    strategy = "source-headings"
    if len(chapters) < 2:
        try:
            chapters = split_by_size(paragraphs, 6000)
        except ChapterError as exc:
            raise ScreenError(str(exc)) from exc
        strategy = "paragraph-boundaries"
    if len(chapters) < 2:
        raise ScreenError("Could not derive two opening chapters")

    pieces: list[str] = []
    remaining = max_chars
    for order, (title, content) in enumerate(chapters[:2], start=1):
        heading = f"[Chapter {order}: {title}]\n"
        body = "\n\n".join(content).strip()
        if remaining <= len(heading):
            break
        chapter_budget = remaining if order == 2 else min(remaining, max_chars // 2)
        piece = heading + body[: chapter_budget - len(heading)]
        pieces.append(piece)
        remaining -= len(piece) + 2
    sample = "\n\n".join(pieces).strip()
    if not sample:
        raise ScreenError("Opening sample is empty")
    return {
        "text": sample,
        "sha256": hashlib.sha256(sample.encode("utf-8")).hexdigest(),
        "chars": len(sample),
        "chapter_count": min(2, len(pieces)),
        "strategy": strategy,
    }


def decoded_input(candidate: dict[str, Any], run_directory: Path, sample_max_chars: int) -> dict[str, Any]:
    title = str(candidate.get("title") or "").strip()
    if not title:
        raise ScreenError("Candidate title is missing")
    if candidate.get("extractionComplete") is not True:
        raise ScreenError(f"{title}: extraction is incomplete")
    like_count = candidate.get("likeCount")
    if isinstance(like_count, bool) or not isinstance(like_count, int) or like_count < 20000:
        raise ScreenError(f"{title}: like count is below 20000")
    decoded_path = Path(str(candidate.get("decodedTextPath") or "")).expanduser().resolve()
    if not path_within_root(decoded_path, run_directory) or not decoded_path.is_file():
        raise ScreenError(f"{title}: decoded text is missing from the run directory")
    try:
        text = decoded_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ScreenError(f"{title}: decoded text is not readable UTF-8") from exc
    full_digest = hashlib.sha256(decoded_path.read_bytes()).hexdigest()
    expected = str(candidate.get("decodedSha256") or "").strip()
    if expected and expected != full_digest:
        raise ScreenError(f"{title}: decoded text hash changed")
    return {
        "candidate": candidate,
        "title": title,
        "type": str(candidate.get("type") or "").strip(),
        "full_digest": full_digest,
        "full_chars": len(text),
        "sample": opening_sample_from_text(text, sample_max_chars),
    }


def completion_url(base_url: str) -> str:
    if base_url.endswith("/chat/completions"):
        return base_url
    return f"{base_url}/chat/completions"


def parse_model_json(content: Any) -> dict[str, Any]:
    text = str(content or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE)
    try:
        raw = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise ScreenError("API response did not contain a JSON object")
        try:
            raw = json.loads(text[start : end + 1])
        except json.JSONDecodeError as exc:
            raise ScreenError("API response JSON is invalid") from exc
    if not isinstance(raw, dict):
        raise ScreenError("API response JSON must be an object")
    decision = str(raw.get("decision") or "").strip().lower()
    if decision in {"uncertain", "unknown", "不确定"}:
        decision = "pass"
    if decision not in {"pass", "reject"}:
        raise ScreenError("API decision must be pass or reject")
    dependency = str(raw.get("localization_dependency") or "").strip().lower()
    if dependency not in {"low", "medium", "high"}:
        raise ScreenError("API localization_dependency must be low, medium, or high")
    signals = raw.get("signals")
    if not isinstance(signals, list):
        raise ScreenError("API signals must be an array")
    normalized_signals = [str(value).strip()[:80] for value in signals if str(value).strip()][:8]
    reason = str(raw.get("reason") or "").strip()
    if not reason:
        raise ScreenError("API reason is missing")
    if dependency == "high":
        decision = "reject"
        reason = "本土化依赖被判定为 high，触发硬门槛。" + reason
    return {
        "decision": decision,
        "localization_dependency": dependency,
        "signals": normalized_signals,
        "reason": reason[:500],
    }


def matching_terms(text: str, terms: tuple[str, ...]) -> list[str]:
    return [term for term in terms if term in text]


def hard_gate_result(item: dict[str, Any]) -> dict[str, Any] | None:
    category = str(item.get("type") or "")
    title = str(item.get("title") or "")
    sample = str((item.get("sample") or {}).get("text") or "")
    content = f"{title}\n{sample}"
    category_match = HARD_CATEGORY.search(category)
    if category_match:
        signal = category_match.group(0)
        return {
            "decision": "reject",
            "localization_dependency": "high",
            "signals": [f"category:{signal}"],
            "reason": f"题材标签明确包含“{signal}”，触发本土化硬门槛。",
            "decision_source": "hard_gate",
            "hard_gate_rule": "category",
            "usage": {},
        }

    xianxia_hits = matching_terms(content, XIANXIA_TERMS)
    if len(xianxia_hits) >= 2 or any(term in XIANXIA_SINGLE_HARD for term in xianxia_hits):
        return {
            "decision": "reject",
            "localization_dependency": "high",
            "signals": xianxia_hits[:8],
            "reason": "开篇明确依赖修仙或仙侠体系，触发硬门槛。",
            "decision_source": "hard_gate",
            "hard_gate_rule": "xianxia_system",
            "usage": {},
        }

    imperial_hits = matching_terms(content, IMPERIAL_TERMS)
    if len(imperial_hits) >= 3:
        return {
            "decision": "reject",
            "localization_dependency": "high",
            "signals": imperial_hits[:8],
            "reason": "开篇高度依赖中国宫廷、朝堂或官阶体系，触发硬门槛。",
            "decision_source": "hard_gate",
            "hard_gate_rule": "imperial_system",
            "usage": {},
        }

    local_hits = matching_terms(content, LOCAL_SYSTEM_TERMS)
    if len(local_hits) >= 3:
        return {
            "decision": "reject",
            "localization_dependency": "high",
            "signals": local_hits[:8],
            "reason": "开篇高度依赖中国神话、宗族或传统制度，触发硬门槛。",
            "decision_source": "hard_gate",
            "hard_gate_rule": "local_system",
            "usage": {},
        }
    return None


def request_screen(item: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    hard_result = hard_gate_result(item)
    if hard_result is not None:
        return hard_result
    payload: dict[str, Any] = {
        "model": config["model"],
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    f"Title: {item['title']}\n"
                    f"Category: {item.get('type') or 'unknown'}\n\n"
                    f"Opening sample:\n{item['sample']['text']}"
                ),
            },
        ],
        "temperature": 0.1,
        "max_tokens": 500,
        "stream": False,
        "response_format": {"type": "json_object"},
    }
    if urlsplit(config["base_url"]).hostname == "api.deepseek.com":
        payload["thinking"] = {"type": "disabled"}
    headers = {
        "Authorization": f"Bearer {config['api_key']}",
        "Content-Type": "application/json",
    }
    last_error = "unknown API failure"
    for attempt in range(1, config["attempts"] + 1):
        try:
            response = requests.post(
                completion_url(config["base_url"]),
                headers=headers,
                json=payload,
                timeout=config["timeout"],
            )
            if response.status_code >= 400:
                try:
                    body = response.json()
                    detail = str((body.get("error") or {}).get("message") or body.get("message") or "")
                except (ValueError, AttributeError):
                    detail = ""
                last_error = f"HTTP {response.status_code}" + (f": {detail[:300]}" if detail else "")
                if response.status_code not in TRANSIENT_STATUS:
                    raise ScreenError(last_error)
            else:
                body = response.json()
                choices = body.get("choices") if isinstance(body, dict) else None
                if not isinstance(choices, list) or not choices:
                    raise ScreenError("API response has no choices")
                message = choices[0].get("message") if isinstance(choices[0], dict) else None
                content = message.get("content") if isinstance(message, dict) else None
                try:
                    result = parse_model_json(content)
                except ScreenError as exc:
                    last_error = str(exc)
                else:
                    result["usage"] = body.get("usage") if isinstance(body.get("usage"), dict) else {}
                    result["decision_source"] = "api"
                    result["hard_gate_rule"] = "api_high_dependency" if result["localization_dependency"] == "high" else None
                    return result
        except ScreenError:
            raise
        except (requests.RequestException, ValueError) as exc:
            last_error = str(exc)
        if attempt < config["attempts"]:
            time.sleep(min(2 ** (attempt - 1), 8))
    raise ScreenError(last_error)


def candidate_paths(candidate: dict[str, Any], run_directory: Path) -> list[Path]:
    raw_paths = [
        candidate.get("rawTextPath"),
        candidate.get("fontPath"),
        candidate.get("decodedTextPath"),
        *(candidate.get("artifactPaths") or []),
    ]
    paths: list[Path] = []
    for raw_path in raw_paths:
        if not raw_path:
            continue
        resolved = Path(str(raw_path)).expanduser().resolve()
        if not path_within_root(resolved, run_directory):
            raise ScreenError(f"Refusing to delete a path outside the run directory: {resolved}")
        paths.append(resolved)
    return list(dict.fromkeys(paths))


def remove_candidate_files(candidate: dict[str, Any], run_directory: Path) -> None:
    for file_path in candidate_paths(candidate, run_directory):
        file_path.unlink(missing_ok=True)


def summary(state: dict[str, Any]) -> dict[str, Any]:
    reviewed = [item for item in state["candidates"] if item.get("status") == "reviewed"]
    suitable = [item for item in reviewed if item.get("verdict") == "Suitable"]
    queued = [item for item in state["candidates"] if item.get("status") == "ready_for_review"]
    return {
        "target": state["target"],
        "screened": len(reviewed),
        "completedSelections": len(suitable),
        "suitable": len(suitable),
        "rejected": len(reviewed) - len(suitable),
        "queuedForScreening": len(queued),
        "feedExhausted": bool(state.get("feedExhausted")),
    }


def save_state(path: Path, state: dict[str, Any], action: str) -> None:
    state["lastAction"] = action
    state["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    atomic_write_json(path, state)


def discard_ready_candidates(state: dict[str, Any], run_directory: Path) -> bool:
    changed = False
    for candidate in state["candidates"]:
        if candidate.get("status") != "ready_for_review":
            continue
        changed = True
        candidate.update(
            status="discarded",
            discardedAt=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            discardReason="Suitable target reached",
        )
        try:
            remove_candidate_files(candidate, run_directory)
        except Exception as exc:
            candidate["cleanupError"] = str(exc)
    return changed


def screen_run(run_state_path: Path, config: dict[str, Any]) -> dict[str, Any]:
    state_path = run_state_path.expanduser().resolve()
    run_directory = state_path.parent
    try:
        state = json.loads(state_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ScreenError(f"Cannot read run state: {state_path}") from exc
    if not isinstance(state, dict) or not isinstance(state.get("candidates"), list):
        raise ScreenError("Invalid run-state structure")
    if state.get("screenPipelineVersion") != 2:
        raise ScreenError("This run predates the opening-screen pipeline; start a new run directory")
    target = state.get("target")
    if isinstance(target, bool) or not isinstance(target, int) or target < 1:
        raise ScreenError("Invalid run-state target")

    errors: list[dict[str, str]] = []
    attempted_sequences: set[Any] = set()
    while summary(state)["completedSelections"] < target:
        pending = [
            item
            for item in state["candidates"]
            if item.get("status") == "ready_for_review"
            and item.get("sequence") not in attempted_sequences
        ]
        if not pending:
            break
        wave = pending[: config["concurrency"]]
        prepared: list[dict[str, Any]] = []
        for candidate in wave:
            attempted_sequences.add(candidate.get("sequence"))
            try:
                prepared.append(decoded_input(candidate, run_directory, config["sample_max_chars"]))
            except ScreenError as exc:
                candidate.update(
                    status="failed",
                    failureStage="screen_input",
                    error=str(exc),
                    failedAt=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                )
                save_state(state_path, state, f"failed:{candidate.get('title', '')}:screen_input")
                errors.append({"title": str(candidate.get("title") or ""), "error": str(exc)})
        if not prepared:
            continue

        with ThreadPoolExecutor(max_workers=min(config["concurrency"], len(prepared))) as pool:
            futures = [pool.submit(request_screen, item, config) for item in prepared]
            for item, future in zip(prepared, futures):
                candidate = item["candidate"]
                candidate["screeningAttempts"] = int(candidate.get("screeningAttempts") or 0) + 1
                try:
                    result = future.result()
                except Exception as exc:
                    message = str(exc)
                    candidate["screeningError"] = message
                    candidate["screeningErrorAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    save_state(state_path, state, f"screen_retry_pending:{candidate.get('title', '')}")
                    errors.append({"title": item["title"], "error": message})
                    continue

                screened_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                verdict = "Suitable" if result["decision"] == "pass" else "Not suitable"
                candidate.update(
                    status="reviewed",
                    verdict=verdict,
                    reason=result["reason"],
                    decodedSha256=item["full_digest"],
                    decodedTextLength=item["full_chars"],
                    screenMethod=METHOD,
                    screenedAt=screened_at,
                    screeningReceipt={
                        "method": METHOD,
                        "promptVersion": PROMPT_VERSION,
                        "model": config["model"],
                        "sampleSha256": item["sample"]["sha256"],
                        "sampleChars": item["sample"]["chars"],
                        "sampleMaxChars": config["sample_max_chars"],
                        "chapterCount": item["sample"]["chapter_count"],
                        "chapterStrategy": item["sample"]["strategy"],
                        "fullDecodedSha256": item["full_digest"],
                        "localizationDependency": result["localization_dependency"],
                        "signals": result["signals"],
                        "decisionSource": result.get("decision_source", "api"),
                        "hardGateRule": result.get("hard_gate_rule"),
                        "screenedAt": screened_at,
                    },
                )
                candidate.pop("screeningError", None)
                candidate.pop("screeningErrorAt", None)
                save_state(state_path, state, f"screened:{item['title']}:{verdict}")
                if verdict == "Not suitable" or state.get("mode") == "review-only":
                    try:
                        remove_candidate_files(candidate, run_directory)
                    except Exception as exc:
                        candidate["cleanupError"] = str(exc)
                        save_state(state_path, state, f"cleanup_failed:{item['title']}")
                if summary(state)["completedSelections"] >= target:
                    break

        if summary(state)["completedSelections"] >= target:
            discard_ready_candidates(state, run_directory)
            save_state(state_path, state, "screen_target_reached")
            break

    if summary(state)["completedSelections"] >= target:
        changed = discard_ready_candidates(state, run_directory)
        if changed:
            save_state(state_path, state, "screen_target_reached")

    result_summary = summary(state)
    retryable_errors = any(
        candidate.get("status") == "ready_for_review" and candidate.get("screeningError")
        for candidate in state["candidates"]
    )
    return {
        "ok": result_summary["completedSelections"] >= target or not retryable_errors,
        "status": "target_reached" if result_summary["completedSelections"] >= target else "screening_complete",
        "mustRetry": bool(retryable_errors and result_summary["completedSelections"] < target),
        "errors": errors,
        "summary": result_summary,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-state", type=Path)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--check-config", action="store_true")
    parser.add_argument("--json", action="store_true")
    return parser


def emit(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)
    elif payload.get("ok"):
        print(payload.get("status", "ok"))
    else:
        print(payload.get("error") or "Screening failed", file=sys.stderr)


def main(argv: Sequence[str] | None = None) -> int:
    configure_utf8_streams()
    args = build_parser().parse_args(argv)
    try:
        config = load_config(args.config)
        if args.check_config:
            result = {
                "ok": True,
                "config_valid": True,
                "base_url": config["base_url"],
                "model": config["model"],
                "concurrency": config["concurrency"],
                "sample_max_chars": config["sample_max_chars"],
            }
        else:
            if args.run_state is None:
                raise ScreenError("--run-state is required")
            with screening_lock(args.run_state.expanduser().resolve().parent):
                result = screen_run(args.run_state, config)
    except Exception as exc:
        result = {"ok": False, "error": str(exc)}
    emit(result, args.json)
    return 0 if result.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
