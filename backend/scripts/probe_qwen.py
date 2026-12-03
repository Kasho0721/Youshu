#!/usr/bin/env python3
"""Qwen 端点探测：文本 / 流式 / 图片 / JSON 模式 / 并发。"""

import argparse
import base64
import io
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from dotenv import load_dotenv
from openai import OpenAI
from PIL import Image, ImageOps

BACKEND_DIR = Path(__file__).resolve().parent.parent
ENV_PATH = BACKEND_DIR / ".env"
IMAGE_PATH = Path(__file__).resolve().parent / "sample_invoice.jpg"
TIMEOUT = 60.0  # 单请求超时 60 秒
TAX_QUESTION = "小规模纳税人增值税征收率是多少？用一句话回答。"
INVOICE_FIELDS = ("date", "seller", "buyer", "amount", "tax_rate", "tax_amount", "total", "category_suggestion")
IMAGE_PROMPT = "请识别这张发票图片，只输出 JSON（不要 markdown 代码块），字段：" + ", ".join(INVOICE_FIELDS) + "。"
FENCE = chr(96) * 3  # markdown 代码块围栏，避免源码直接出现反引号
RESULTS = []  # 汇总结果：(测试名, True/False/None, 关键指标, 备注)

def record(name, ok, metric, note=""):
    """记录单项结果，ok=None 表示跳过"""
    RESULTS.append((name, ok, metric, note))

def mask(key):
    """密钥脱敏：最多显示前 4 位"""
    return key[:4] + "***" if key else "(未设置)"

def err_text(exc):
    """错误摘要，限制长度避免刷屏"""
    return f"{type(exc).__name__}: {exc}"[:300]

def load_config():
    """加载 backend/.env；缺变量时打印友好提示并退出"""
    load_dotenv(ENV_PATH)
    names = {"base_url": "QWEN_BASE_URL", "api_key": "QWEN_API_KEY", "model": "QWEN_MODEL"}
    cfg = {key: os.getenv(env, "").strip() for key, env in names.items()}
    missing = [names[key] for key, value in cfg.items() if not value]
    if missing:
        print("=" * 64)
        print("[配置缺失] 未设置：" + ", ".join(missing))
        if ENV_PATH.exists():
            print(f"请补全 {ENV_PATH} 后重试。")
        else:
            print(f"未找到 {ENV_PATH}，请先执行：")
            print(f"  cp {BACKEND_DIR}/.env.example {BACKEND_DIR}/.env")
            print("然后填写 QWEN_BASE_URL / QWEN_API_KEY / QWEN_MODEL。")
        print("=" * 64)
        sys.exit(1)
    return cfg

def pad(text, width):
    """按终端显示宽度补空格（中文按 2 列计算）"""
    shown = sum(2 if ord(ch) > 127 else 1 for ch in str(text))
    return str(text) + " " * max(0, width - shown)

def t1_basic(client, model):
    """T1：基础文本对话"""
    print("\n[T1] 基础文本")
    start = time.perf_counter()
    try:
        resp = client.chat.completions.create(
            model=model, messages=[{"role": "user", "content": TAX_QUESTION}]
        )
        elapsed = time.perf_counter() - start
        reply = (resp.choices[0].message.content or "").strip()
        print(f"回复：{reply}\n总耗时：{elapsed:.2f}s")
        if resp.usage:
            print(f"usage：prompt={resp.usage.prompt_tokens} "
                  f"completion={resp.usage.completion_tokens} total={resp.usage.total_tokens}")
        tokens = resp.usage.total_tokens if resp.usage else "N/A"
        record("T1 基础文本", True, f"{elapsed:.2f}s", f"total_tokens={tokens}")
    except Exception as exc:
        print(f"失败：{err_text(exc)}")
        record("T1 基础文本", False, "-", err_text(exc))

def t2_stream(client, model):
    """T2：流式输出，统计首 token 与总耗时"""
    print("\n[T2] 流式输出")
    start = time.perf_counter()
    first_token = None
    try:
        stream = client.chat.completions.create(
            model=model, messages=[{"role": "user", "content": TAX_QUESTION}], stream=True
        )
        print("回复：", end="", flush=True)
        for chunk in stream:
            delta = chunk.choices[0].delta if chunk.choices else None  # 跳过空 choices 结束块
            text = (delta.content or getattr(delta, "reasoning_content", None)) if delta else None
            if text:
                first_token = first_token or time.perf_counter() - start
                print(text, end="", flush=True)
        total = time.perf_counter() - start
        print()
        if first_token is None:
            print("未收到任何内容")
            record("T2 流式输出", False, "无内容", f"总耗时 {total:.2f}s")
            return
        print(f"首 token：{first_token:.2f}s，总耗时：{total:.2f}s")
        record("T2 流式输出", True, f"首token {first_token:.2f}s", f"总耗时 {total:.2f}s")
    except Exception as exc:
        print(f"\n失败：{err_text(exc)}")
        record("T2 流式输出", False, "-", err_text(exc))

def encode_image(path):
    """压缩图片（长边≤1600、质量 85）并返回 data URL"""
    with Image.open(path) as img:
        img = ImageOps.exif_transpose(img).convert("RGB")
        if max(img.size) > 1600:
            img.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
        buffer = io.BytesIO()
        img.save(buffer, format="JPEG", quality=85)
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")

def strip_fence(text):
    """去掉可能存在的 markdown 代码块围栏"""
    match = re.search(FENCE + r"(?:json)?\s*(.*?)" + FENCE, text, re.S | re.I)
    return (match.group(1) if match else text).strip()

def t3_image(client, model):
    """T3：图片识别并要求输出 JSON"""
    print("\n[T3] 图片识别")
    if not IMAGE_PATH.exists():
        print(f"跳过：未找到 {IMAGE_PATH}（请放入真实发票照片）")
        record("T3 图片识别", None, "跳过", "缺少 sample_invoice.jpg")
        return
    try:
        messages = [{"role": "user", "content": [
            {"type": "text", "text": IMAGE_PROMPT},
            {"type": "image_url", "image_url": {"url": encode_image(IMAGE_PATH)}},
        ]}]
        resp = client.chat.completions.create(model=model, messages=messages)
        reply = (resp.choices[0].message.content or "").strip()
        print(f"原始回复：{reply[:500]}")
        parsed = json.loads(strip_fence(reply))
        print("JSON 解析：成功")
        print("解析结果：" + json.dumps(parsed, ensure_ascii=False, indent=2))
        missing = [f for f in INVOICE_FIELDS if f not in parsed]
        record("T3 图片识别", True, "JSON 解析成功", f"字段数={len(parsed)}" + (f"，缺失：{','.join(missing)}" if missing else ""))
    except json.JSONDecodeError:
        print("JSON 解析：失败（回复不是合法 JSON）")
        record("T3 图片识别", False, "JSON 解析失败", "回复非合法 JSON")
    except Exception as exc:
        print(f"失败：{err_text(exc)}")
        record("T3 图片识别", False, "-", err_text(exc))

def t4_json_mode(client, model):
    """T4：response_format=json_object 是否支持"""
    print("\n[T4] JSON 模式")
    try:
        messages = [{"role": "user", "content": "请只输出 JSON 对象，包含字段 answer，并用一句话回答：" + TAX_QUESTION}]
        resp = client.chat.completions.create(model=model, messages=messages, response_format={"type": "json_object"})
        reply = (resp.choices[0].message.content or "").strip()
        print(f"回复：{reply[:500]}")
        json.loads(strip_fence(reply))
        print("JSON 解析：成功（支持 response_format）")
        record("T4 JSON 模式", True, "支持", "JSON 解析成功")
    except json.JSONDecodeError:
        print("JSON 解析：失败（接口接受参数但返回非 JSON）")
        record("T4 JSON 模式", False, "解析失败", "返回内容非 JSON")
    except Exception as exc:
        print(f"不支持 response_format=json_object：{err_text(exc)}")
        record("T4 JSON 模式", False, "不支持", err_text(exc))

def t5_concurrency(client, model):
    """T5：5 个并发短请求"""
    print("\n[T5] 并发 5 请求")
    prompt = "用一句话说明增值税的定义。"

    def one_request():
        start = time.perf_counter()
        client.chat.completions.create(model=model, messages=[{"role": "user", "content": prompt}])
        return time.perf_counter() - start

    latencies, errors = [], []
    with ThreadPoolExecutor(max_workers=5) as pool:
        futures = [pool.submit(one_request) for _ in range(5)]
        for future in as_completed(futures):
            try:
                latencies.append(future.result())
            except Exception as exc:
                errors.append(exc)

    success = len(latencies)
    average = sum(latencies) / success if success else 0.0
    average_text = f"{average:.2f}s" if success else "N/A"
    print(f"成功：{success}/5，平均耗时：{average_text}")
    if errors:
        print("失败原因：\n" + "\n".join(" - " + err_text(e) for e in errors))
        limited = [e for e in errors if getattr(e, "status_code", None) == 429 or "429" in str(e)]
        if limited:  # 单独提示限流
            print(f"注意：检测到 {len(limited)} 个 429 限流，建议降低并发或稍后重试")
        record("T5 并发", False, average_text, f"成功 {success}/5，限流 {len(limited)}")
    else:
        record("T5 并发", True, average_text, "成功 5/5")

def print_summary():
    """输出汇总表"""
    print("\n" + "=" * 64)
    print(pad("测试", 14) + pad("结果", 8) + pad("关键指标", 22) + "备注")
    print("-" * 64)
    for name, ok, metric, note in RESULTS:
        status = "通过" if ok is True else ("失败" if ok is False else "跳过")
        print(pad(name, 14) + pad(status, 8) + pad(metric, 22) + note)
    print("=" * 64)

TESTS = {"T1": t1_basic, "T2": t2_stream, "T3": t3_image, "T4": t4_json_mode, "T5": t5_concurrency}

def main():
    parser = argparse.ArgumentParser(description="Qwen 端点探测脚本")
    parser.add_argument("--only", default="", help="只运行指定测试，逗号分隔，如 T1,T3")
    parser.add_argument("--model", default="", help="覆盖 .env 中的 QWEN_MODEL")
    args = parser.parse_args()

    selected = [item.strip().upper() for item in args.only.split(",") if item.strip()]
    unknown = [item for item in selected if item not in TESTS]
    if unknown:
        print(f"[错误] 未知测试项：{', '.join(unknown)}（可选 T1/T2/T3/T4/T5）")
        sys.exit(1)
    cfg = load_config()
    model = args.model.strip() or cfg["model"]
    if not selected:
        selected = list(TESTS)

    print("Qwen 端点探测")
    print(f"base_url = {cfg['base_url']}\nmodel    = {model}")
    print(f"api_key  = {mask(cfg['api_key'])}")  # 绝不打印完整密钥
    # 关闭自动重试：避免重试掩盖 429 并抬高探测延迟
    client = OpenAI(base_url=cfg["base_url"], api_key=cfg["api_key"], timeout=TIMEOUT, max_retries=0)

    for name in selected:
        try:
            TESTS[name](client, model)
        except Exception as exc:  # 双保险：单项异常不影响后续
            print(f"\n[{name}] 异常：{err_text(exc)}")
            record(name, False, "-", err_text(exc))

    print_summary()

if __name__ == "__main__":
    main()
